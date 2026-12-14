"""Vision: Global hotkey Vision AI assistant for multiple-choice screens.

Runs silently in the Windows background (no console or taskbar button) with a
system tray icon and optional non-intrusive toast notifications.
Press Ctrl+Shift to capture the active monitor, identify the best answer via a
multimodal Vision model, and smoothly move the mouse cursor to it.
Press Ctrl+Shift+Q (or use the tray menu) to exit cleanly.
"""

from __future__ import annotations

import base64
import ctypes
from dataclasses import dataclass
from datetime import datetime
import io
import json
import math
import os
from pathlib import Path
import queue
import random
import re
import sys
import threading
import time
from typing import Any, Callable, Mapping, Protocol, Sequence
import webbrowser


def enable_dpi_awareness() -> None:
    """Enable Per-Monitor DPI awareness on Windows before GUI/screen imports.

    Without this, Windows display scaling (125%, 150%, etc.) causes a mismatch
    between screenshot pixel dimensions and mouse cursor coordinates.
    """
    if sys.platform != "win32":
        return
    try:
        # 2 = PROCESS_PER_MONITOR_DPI_AWARE
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


# Must run before importing mss, pyautogui, or tkinter.
enable_dpi_awareness()

from dotenv import load_dotenv  # noqa: E402
from PIL import Image, ImageDraw  # noqa: E402

try:
    import tkinter as tk
except Exception:  # pragma: no cover - optional if Tk is unavailable
    tk = None  # type: ignore[assignment]


APP_DIR = Path(__file__).resolve().parent
LOG_FILE = APP_DIR / "app.log"
ICON_FILE = APP_DIR / "vision.ico" if (APP_DIR / "vision.ico").exists() else APP_DIR / "app.ico"
ENV_FILE = APP_DIR / ".env"

DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"
GEMINI_FALLBACK_MODELS = (
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-3.5-flash",
    "gemini-3.8-flash",
    "gemini-2.5-pro",
)
DEFAULT_OPENAI_MODEL = "gpt-4o"
DEFAULT_TIMEOUT_SECONDS = 35.0
DEFAULT_THINKING_BUDGET = 2048
MAX_IMAGE_DIMENSION = 2560
TRIGGER_COOLDOWN_SECONDS = 0.6
MAX_LOG_BYTES = 512 * 1024

# Windows virtual-key codes for layout-independent hotkeys.
VK_Q = 0x51
VK_CONTROL = 0x11
VK_SHIFT = 0x10

# Win32 extended window styles to keep overlay out of Taskbar / Alt+Tab / focus.
GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_APPWINDOW = 0x00040000
WS_EX_NOACTIVATE = 0x08000000
ERROR_ALREADY_EXISTS = 183

_LOG_LOCK = threading.Lock()
_MUTEX_HANDLE: Any = None

VISION_PROMPT = """\
You are an expert academic, technical, and logical reasoning assistant analyzing a screenshot that may contain a test or multiple-choice question.

Careful Analysis Process:
1. Read the ENTIRE question prompt, any accompanying code, formulas, tables, charts, or diagrams, and EVERY visible answer option word-for-word.
2. Watch closely for negations and qualifiers ("NOT", "EXCEPT", "FALSE", "LEAST", "INCORRECT", "ALWAYS", "NEVER"), units, signs, and off-by-one details.
3. In the "reasoning" field, solve the problem step by step BEFORE selecting an answer:
   - Perform calculations explicitly, trace code line by line, or verify facts/grammar carefully.
   - Briefly verify why the chosen option is right and why the distracting options are wrong.
4. If multiple questions appear on screen, answer the active, highlighted, or most centered unanswered question.
5. Verify that "answer_text" matches the exact chosen option and "box_2d" tightly encloses THAT exact option (not a neighbor).

Return STRICT JSON ONLY (no markdown, no text outside JSON) with this exact key order:
{
  "found": true,
  "question": "concise statement of the question",
  "reasoning": "step-by-step solution and verification",
  "answer_text": "exact text of the chosen answer option",
  "box_2d": [ymin, xmin, ymax, xmax]
}

Rules for box_2d:
- Coordinates MUST be integers normalized to a 0-1000 scale relative to the full screenshot
  ([0, 0] is top-left, [1000, 1000] is bottom-right).
- box_2d MUST tightly enclose the clickable text, button, or row of the chosen answer.
- If no multiple-choice question is clearly visible, return:
  {"found": false, "question": "", "reasoning": "", "answer_text": "", "box_2d": []}
"""


@dataclass(frozen=True)
class AppConfig:
    """Runtime configuration loaded from environment variables."""

    api_key: str
    provider: str = "gemini"
    model: str = DEFAULT_GEMINI_MODEL
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    thinking_budget: int = DEFAULT_THINKING_BUDGET
    move_duration_seconds: float = 0.25
    show_toast: bool = False
    show_tray: bool = True

    @classmethod
    def from_env(cls) -> "AppConfig":
        """Load configuration from `.env` and environment variables."""
        load_dotenv(dotenv_path=ENV_FILE)

        provider = os.getenv("PROVIDER", "gemini").strip().lower() or "gemini"
        if provider not in {"gemini", "openai"}:
            provider = "gemini"

        api_key = (
            os.getenv("API_KEY")
            or os.getenv("GEMINI_API_KEY")
            or os.getenv("OPENAI_API_KEY")
            or ""
        ).strip()

        default_model = (
            DEFAULT_GEMINI_MODEL if provider == "gemini" else DEFAULT_OPENAI_MODEL
        )
        model = os.getenv("MODEL", default_model).strip() or default_model

        raw_timeout = os.getenv("REQUEST_TIMEOUT", str(DEFAULT_TIMEOUT_SECONDS)).strip()
        try:
            timeout_seconds = max(5.0, float(raw_timeout))
        except ValueError:
            timeout_seconds = DEFAULT_TIMEOUT_SECONDS

        raw_budget = os.getenv("THINKING_BUDGET", str(DEFAULT_THINKING_BUDGET)).strip()
        try:
            thinking_budget = max(0, min(8192, int(raw_budget)))
        except ValueError:
            thinking_budget = DEFAULT_THINKING_BUDGET

        raw_duration = os.getenv("MOVE_DURATION", "0.25").strip()
        try:
            move_duration_seconds = max(0.0, min(2.0, float(raw_duration)))
        except ValueError:
            move_duration_seconds = 0.25

        def parse_bool(name: str, default: bool = True) -> bool:
            val = os.getenv(name)
            if val is None:
                return default
            return val.strip().lower() not in {"0", "false", "no", "off"}

        return cls(
            api_key=api_key,
            provider=provider,
            model=model,
            timeout_seconds=timeout_seconds,
            thinking_budget=thinking_budget,
            move_duration_seconds=move_duration_seconds,
            show_toast=parse_bool("SHOW_TOAST", False),
            show_tray=parse_bool("SHOW_TRAY", True),
        )

    def has_valid_key(self) -> bool:
        """Return True if an API key appears to be configured."""
        return bool(self.api_key) and self.api_key != "your_api_key_here"


def save_env_config(
    provider: str,
    api_key: str,
    env_path: Path = ENV_FILE,
    example_path: Path | None = None,
) -> None:
    """Persist PROVIDER and API_KEY to `.env` and update current environment."""
    clean_provider = provider.strip().lower()
    if clean_provider not in {"gemini", "openai"}:
        clean_provider = "gemini"
    clean_key = api_key.strip()

    if example_path is None:
        example_path = env_path.parent / ".env.example"

    if env_path.exists():
        lines = env_path.read_text(encoding="utf-8").splitlines()
    elif example_path.exists():
        lines = example_path.read_text(encoding="utf-8").splitlines()
    else:
        lines = ["PROVIDER=gemini", "API_KEY="]

    updated: list[str] = []
    seen_provider = False
    seen_key = False
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("PROVIDER="):
            updated.append(f"PROVIDER={clean_provider}")
            seen_provider = True
        elif stripped.startswith("API_KEY="):
            updated.append(f"API_KEY={clean_key}")
            seen_key = True
        else:
            updated.append(line)

    if not seen_provider:
        updated.insert(0, f"PROVIDER={clean_provider}")
    if not seen_key:
        updated.append(f"API_KEY={clean_key}")

    env_path.write_text("\n".join(updated) + "\n", encoding="utf-8")
    os.environ["PROVIDER"] = clean_provider
    os.environ["API_KEY"] = clean_key


def _enable_win11_rounded_window(hwnd: int) -> None:
    """Apply Windows 11 native rounded corners and subtle border to a window."""
    if sys.platform != "win32" or not hwnd:
        return
    try:
        dwmapi = ctypes.windll.dwmapi
        # DWMWA_WINDOW_CORNER_PREFERENCE = 33, DWMWCP_ROUND = 2
        pref = ctypes.c_int(2)
        dwmapi.DwmSetWindowAttribute(hwnd, 33, ctypes.byref(pref), ctypes.sizeof(pref))
        # DWMWA_BORDER_COLOR = 34, COLORREF = 0x002E2C2C (BGR for #2C2C2E)
        border = ctypes.c_int(0x002E2C2C)
        dwmapi.DwmSetWindowAttribute(hwnd, 34, ctypes.byref(border), ctypes.sizeof(border))
    except Exception:
        pass


def _make_pill_photo(
    width: int,
    height: int,
    radius: int,
    fill: tuple[int, int, int, int],
    bg: tuple[int, int, int, int],
    border: tuple[int, int, int, int] | None = None,
    border_px: int = 1,
) -> Any:
    """Render an anti-aliased rounded rectangle as an ImageTk.PhotoImage."""
    from PIL import ImageTk

    scale = 2
    img = Image.new("RGBA", (width * scale, height * scale), bg)
    draw = ImageDraw.Draw(img)
    pad = border_px * scale if border else 0
    draw.rounded_rectangle(
        (0, 0, width * scale - 1, height * scale - 1),
        radius=radius * scale,
        fill=fill,
        outline=border if border else None,
        width=pad,
    )
    resized = img.resize((width, height), Image.Resampling.LANCZOS)
    return ImageTk.PhotoImage(resized)


def prompt_first_run_setup(current_provider: str = "gemini") -> bool:
    """Show an iOS-inspired dark setup sheet when API_KEY is missing."""
    if tk is None:
        return False

    from PIL import ImageTk

    saved = False
    root = tk.Tk()
    root.withdraw()
    root.overrideredirect(True)
    root.attributes("-topmost", True)

    bg_hex = "#111113"
    chroma_hex = "#010203"
    bg_rgba = (17, 17, 19, 255)
    card_rgba = (28, 28, 30, 255)
    active_seg_rgba = (52, 52, 56, 255)
    border_rgba = (48, 48, 52, 255)
    focus_border_rgba = (10, 132, 255, 255)

    root.configure(bg=chroma_hex, highlightthickness=0)
    if sys.platform == "win32":
        try:
            root.wm_attributes("-transparentcolor", chroma_hex)
        except Exception:
            root.configure(bg=bg_hex)
            chroma_hex = bg_hex

    dpi_scale = max(1.0, min(2.0, float(root.winfo_fpixels("1i")) / 96.0))
    px = lambda val: round(val * dpi_scale)

    win_w = px(390)
    win_h = px(442)
    pad_x = px(28)
    inner_w = win_w - pad_x * 2

    canvas = tk.Canvas(
        root,
        width=win_w,
        height=win_h,
        bg=chroma_hex,
        highlightthickness=0,
        bd=0,
    )
    canvas.pack(fill="both", expand=True)

    # Keep PhotoImage references alive for the window lifetime.
    refs: list[Any] = []

    # Crisp rounded iOS sheet backdrop with 1px border (no square edges)
    from PIL import ImageTk as _ImageTk

    sheet_img = Image.new("RGBA", (win_w, win_h), (1, 2, 3, 255) if chroma_hex == "#010203" else bg_rgba)
    ImageDraw.Draw(sheet_img).rounded_rectangle(
        (0, 0, win_w - 1, win_h - 1),
        radius=px(24),
        fill=bg_rgba,
        outline=(44, 44, 48, 255),
        width=1,
    )
    sheet_photo = _ImageTk.PhotoImage(sheet_img)
    refs.append(sheet_photo)
    canvas.create_image(0, 0, image=sheet_photo, anchor="nw")

    # Subtle top drag grabber pill (iOS sheet handle)
    grabber = _make_pill_photo(px(38), px(5), px(3), (72, 72, 76, 255), bg_rgba)
    refs.append(grabber)
    canvas.create_image(win_w // 2, px(14), image=grabber, anchor="center")

    # Circular close button at top-right
    close_size = px(28)
    close_idle = _make_pill_photo(close_size, close_size, close_size // 2, (36, 36, 38, 255), bg_rgba)
    close_hover = _make_pill_photo(close_size, close_size, close_size // 2, (58, 58, 62, 255), bg_rgba)
    refs.extend([close_idle, close_hover])
    close_bg_id = canvas.create_image(win_w - px(26), px(26), image=close_idle, anchor="center")
    close_txt_id = canvas.create_text(
        win_w - px(26),
        px(25),
        text="✕",
        fill="#a1a1aa",
        font=("Segoe UI", 10, "bold"),
    )

    def on_cancel(_event: Any = None) -> None:
        root.destroy()

    for tag in (close_bg_id, close_txt_id):
        canvas.tag_bind(tag, "<Button-1>", on_cancel)
        canvas.tag_bind(tag, "<Enter>", lambda _e: canvas.itemconfigure(close_bg_id, image=close_hover))
        canvas.tag_bind(tag, "<Leave>", lambda _e: canvas.itemconfigure(close_bg_id, image=close_idle))

    # App logo centered at top
    logo_path = APP_DIR / "logo.png"
    if logo_path.exists():
        try:
            logo_sz = px(58)
            logo_img = Image.open(logo_path).convert("RGBA").resize(
                (logo_sz, logo_sz), Image.Resampling.LANCZOS
            )
            logo_photo = ImageTk.PhotoImage(logo_img)
            refs.append(logo_photo)
            canvas.create_image(win_w // 2, px(64), image=logo_photo, anchor="center")
        except Exception:
            pass

    # Title & subtitle
    canvas.create_text(
        win_w // 2,
        px(114),
        text="Welcome to Vision",
        fill="#ffffff",
        font=("Segoe UI", 17, "bold"),
    )
    canvas.create_text(
        win_w // 2,
        px(140),
        text="Add your API key to enable smart screen guidance",
        fill="#8e8e93",
        font=("Segoe UI", 9),
    )

    # iOS Segmented Control for Provider
    seg_w = inner_w
    seg_h = px(40)
    seg_y = px(170)
    seg_bg_photo = _make_pill_photo(seg_w, seg_h, px(12), card_rgba, bg_rgba, border_rgba, 1)
    seg_pill_w = (seg_w - px(8)) // 2
    seg_pill_h = seg_h - px(8)
    seg_active_photo = _make_pill_photo(
        seg_pill_w,
        seg_pill_h,
        px(9),
        active_seg_rgba,
        card_rgba,
        (72, 72, 76, 255),
        1,
    )
    refs.extend([seg_bg_photo, seg_active_photo])

    canvas.create_image(pad_x, seg_y, image=seg_bg_photo, anchor="nw")
    selected_provider = current_provider if current_provider in {"gemini", "openai"} else "gemini"

    pill_left_x = pad_x + px(4)
    pill_right_x = pad_x + px(4) + seg_pill_w
    pill_y = seg_y + px(4)

    seg_pill_id = canvas.create_image(
        pill_left_x if selected_provider == "gemini" else pill_right_x,
        pill_y,
        image=seg_active_photo,
        anchor="nw",
    )
    gem_txt_id = canvas.create_text(
        pill_left_x + seg_pill_w // 2,
        seg_y + seg_h // 2,
        text="Gemini",
        fill="#ffffff" if selected_provider == "gemini" else "#8e8e93",
        font=("Segoe UI", 10, "bold" if selected_provider == "gemini" else "normal"),
    )
    oai_txt_id = canvas.create_text(
        pill_right_x + seg_pill_w // 2,
        seg_y + seg_h // 2,
        text="OpenAI",
        fill="#ffffff" if selected_provider == "openai" else "#8e8e93",
        font=("Segoe UI", 10, "bold" if selected_provider == "openai" else "normal"),
    )

    # Rounded Input Field
    inp_y = px(228)
    inp_h = px(46)
    inp_idle = _make_pill_photo(inner_w, inp_h, px(13), card_rgba, bg_rgba, border_rgba, 1)
    inp_focus = _make_pill_photo(inner_w, inp_h, px(13), card_rgba, bg_rgba, focus_border_rgba, 1)
    refs.extend([inp_idle, inp_focus])
    inp_bg_id = canvas.create_image(pad_x, inp_y, image=inp_idle, anchor="nw")

    key_var = tk.StringVar()
    is_masked = [True]
    placeholder = "Paste your API key..."
    showing_placeholder = [True]

    entry = tk.Entry(
        root,
        textvariable=key_var,
        bg="#1c1c1e",
        fg="#636366",
        insertbackground="#0a84ff",
        relief="flat",
        bd=0,
        font=("Segoe UI", 10),
        show="",
    )
    entry.insert(0, placeholder)
    entry_w = inner_w - px(68)
    entry.place(x=pad_x + px(14), y=inp_y + px(12), width=entry_w, height=px(22))

    toggle_id = canvas.create_text(
        pad_x + inner_w - px(16),
        inp_y + inp_h // 2,
        text="Show",
        fill="#8e8e93",
        font=("Segoe UI", 9, "bold"),
        anchor="e",
    )

    def get_real_key() -> str:
        return "" if showing_placeholder[0] else key_var.get().strip()

    def on_entry_focus_in(_event: Any = None) -> None:
        canvas.itemconfigure(inp_bg_id, image=inp_focus)
        if showing_placeholder[0]:
            showing_placeholder[0] = False
            entry.delete(0, "end")
            entry.configure(fg="#ffffff", show="*" if is_masked[0] else "")

    def on_entry_focus_out(_event: Any = None) -> None:
        canvas.itemconfigure(inp_bg_id, image=inp_idle)
        if not entry.get():
            showing_placeholder[0] = True
            entry.configure(fg="#636366", show="")
            entry.insert(0, placeholder)

    entry.bind("<FocusIn>", on_entry_focus_in)
    entry.bind("<FocusOut>", on_entry_focus_out)

    def toggle_mask(_event: Any = None) -> None:
        is_masked[0] = not is_masked[0]
        if not showing_placeholder[0]:
            entry.configure(show="*" if is_masked[0] else "")
        canvas.itemconfigure(toggle_id, text="Show" if is_masked[0] else "Hide")

    canvas.tag_bind(toggle_id, "<Button-1>", toggle_mask)
    canvas.tag_bind(toggle_id, "<Enter>", lambda _e: canvas.itemconfigure(toggle_id, fill="#ffffff"))
    canvas.tag_bind(toggle_id, "<Leave>", lambda _e: canvas.itemconfigure(toggle_id, fill="#8e8e93"))

    # Helper link & error line
    link_y = px(294)
    link_id = canvas.create_text(
        pad_x + px(2),
        link_y,
        text="Get a free Gemini key ↗",
        fill="#0a84ff",
        font=("Segoe UI", 9),
        anchor="w",
    )
    error_id = canvas.create_text(
        win_w // 2,
        px(320),
        text="",
        fill="#ff453a",
        font=("Segoe UI", 9),
    )

    def open_key_page(_event: Any = None) -> None:
        url = (
            "https://aistudio.google.com/apikey"
            if selected_provider == "gemini"
            else "https://platform.openai.com/api-keys"
        )
        webbrowser.open(url)

    canvas.tag_bind(link_id, "<Button-1>", open_key_page)
    canvas.tag_bind(link_id, "<Enter>", lambda _e: canvas.itemconfigure(link_id, font=("Segoe UI", 9, "underline")))
    canvas.tag_bind(link_id, "<Leave>", lambda _e: canvas.itemconfigure(link_id, font=("Segoe UI", 9)))

    def select_provider(target: str) -> None:
        nonlocal selected_provider
        selected_provider = target
        canvas.coords(
            seg_pill_id,
            pill_left_x if target == "gemini" else pill_right_x,
            pill_y,
        )
        canvas.itemconfigure(
            gem_txt_id,
            fill="#ffffff" if target == "gemini" else "#8e8e93",
            font=("Segoe UI", 10, "bold" if target == "gemini" else "normal"),
        )
        canvas.itemconfigure(
            oai_txt_id,
            fill="#ffffff" if target == "openai" else "#8e8e93",
            font=("Segoe UI", 10, "bold" if target == "openai" else "normal"),
        )
        canvas.itemconfigure(
            link_id,
            text="Get a free Gemini key ↗" if target == "gemini" else "Get an OpenAI key ↗",
        )

    for item in (gem_txt_id,):
        canvas.tag_bind(item, "<Button-1>", lambda _e: select_provider("gemini"))
    for item in (oai_txt_id,):
        canvas.tag_bind(item, "<Button-1>", lambda _e: select_provider("openai"))
    canvas.tag_bind(
        seg_pill_id,
        "<Button-1>",
        lambda e: select_provider("gemini" if e.x < pad_x + seg_w // 2 else "openai"),
    )

    # Full-width white iOS pill Continue button
    btn_y = px(344)
    btn_h = px(46)
    btn_idle = _make_pill_photo(inner_w, btn_h, px(14), (255, 255, 255, 255), bg_rgba)
    btn_hover = _make_pill_photo(inner_w, btn_h, px(14), (229, 229, 234, 255), bg_rgba)
    refs.extend([btn_idle, btn_hover])

    btn_bg_id = canvas.create_image(pad_x, btn_y, image=btn_idle, anchor="nw")
    btn_txt_id = canvas.create_text(
        win_w // 2,
        btn_y + btn_h // 2,
        text="Save & Start",
        fill="#000000",
        font=("Segoe UI", 11, "bold"),
    )

    def on_save(_event: Any = None) -> None:
        nonlocal saved
        raw_key = get_real_key()
        if not raw_key or raw_key == "your_api_key_here":
            canvas.itemconfigure(error_id, text="Please paste a valid API key.")
            return
        save_env_config(selected_provider, raw_key)
        saved = True
        root.destroy()

    for tag in (btn_bg_id, btn_txt_id):
        canvas.tag_bind(tag, "<Button-1>", on_save)
        canvas.tag_bind(tag, "<Enter>", lambda _e: canvas.itemconfigure(btn_bg_id, image=btn_hover))
        canvas.tag_bind(tag, "<Leave>", lambda _e: canvas.itemconfigure(btn_bg_id, image=btn_idle))

    # Subtle bottom footer
    canvas.create_text(
        win_w // 2,
        px(412),
        text="Stored locally in .env  •  Ctrl+Shift to scan",
        fill="#636366",
        font=("Segoe UI", 8),
    )

    # Allow dragging the borderless window smoothly
    drag_state = {"x": 0, "y": 0, "active": False}

    def start_drag(event: Any) -> None:
        if event.y < px(165):
            drag_state["x"] = event.x_root - root.winfo_x()
            drag_state["y"] = event.y_root - root.winfo_y()
            drag_state["active"] = True
        else:
            drag_state["active"] = False

    def do_drag(event: Any) -> None:
        if drag_state["active"]:
            root.geometry(f"+{event.x_root - drag_state['x']}+{event.y_root - drag_state['y']}")

    canvas.bind("<ButtonPress-1>", start_drag, add="+")
    canvas.bind("<B1-Motion>", do_drag, add="+")

    root.bind("<Return>", on_save)
    root.bind("<Escape>", on_cancel)
    root.update_idletasks()
    sx, sy = root.winfo_screenwidth(), root.winfo_screenheight()
    root.geometry(f"{win_w}x{win_h}+{(sx - win_w) // 2}+{(sy - win_h) // 2}")
    _enable_win11_rounded_window(root.winfo_id())
    root.deiconify()
    root.focus_force()
    root.mainloop()
    return saved


@dataclass(frozen=True)
class VisionResult:
    """Structured result parsed from the Vision model response."""

    found: bool
    question: str
    answer_text: str
    box_2d: tuple[float, float, float, float] | None
    reasoning: str = ""


class VisionAnalyzer(Protocol):
    """Interface for multimodal screen-analysis providers."""

    def analyze(self, image: Image.Image) -> VisionResult:
        """Analyze a screenshot and return the detected question/answer box."""


def log_status(level: str, message: str) -> None:
    """Append a timestamped status line to app.log and stdout (if attached)."""
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{timestamp}] [{level}] {message}"

    if sys.stdout is not None:
        print(f"[{datetime.now().strftime('%H:%M:%S')}] [{level}] {message}", flush=True)

    with _LOG_LOCK:
        try:
            if LOG_FILE.exists() and LOG_FILE.stat().st_size > MAX_LOG_BYTES:
                LOG_FILE.write_text("", encoding="utf-8")
            with LOG_FILE.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except OSError:
            pass


def strip_markdown_fences(text: str) -> str:
    """Remove surrounding markdown code fences from model output if present."""
    cleaned = text.strip()
    fence_match = re.match(
        r"^```(?:json)?\s*(.*?)\s*```$",
        cleaned,
        flags=re.DOTALL | re.IGNORECASE,
    )
    if fence_match:
        return fence_match.group(1).strip()
    return cleaned


def parse_vision_response(raw_text: str) -> VisionResult:
    """Parse and validate strict JSON returned by the Vision AI."""
    if not raw_text or not raw_text.strip():
        raise ValueError("Vision API returned an empty response.")

    cleaned = strip_markdown_fences(raw_text)
    try:
        payload = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        obj_match = re.search(r"\{.*\}", cleaned, flags=re.DOTALL)
        if not obj_match:
            raise ValueError(f"Malformed JSON response: {exc}") from exc
        try:
            payload = json.loads(obj_match.group(0))
        except json.JSONDecodeError as inner_exc:
            raise ValueError(f"Malformed JSON response: {inner_exc}") from inner_exc

    if not isinstance(payload, dict):
        raise ValueError("Vision JSON payload must be an object.")

    found = bool(payload.get("found", False))
    question = str(payload.get("question", "") or "").strip()
    reasoning = str(payload.get("reasoning", "") or "").strip()
    answer_text = str(payload.get("answer_text", "") or "").strip()

    if not found:
        return VisionResult(
            found=False,
            question=question,
            answer_text=answer_text,
            box_2d=None,
            reasoning=reasoning,
        )

    raw_box = payload.get("box_2d")
    if not isinstance(raw_box, (list, tuple)) or len(raw_box) != 4:
        raise ValueError(f"Invalid box_2d field in Vision response: {raw_box!r}")

    try:
        ymin, xmin, ymax, xmax = (float(v) for v in raw_box)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"box_2d values must be numeric: {raw_box!r}") from exc

    ymin = max(0.0, min(1000.0, ymin))
    xmin = max(0.0, min(1000.0, xmin))
    ymax = max(0.0, min(1000.0, ymax))
    xmax = max(0.0, min(1000.0, xmax))
    if ymin > ymax:
        ymin, ymax = ymax, ymin
    if xmin > xmax:
        xmin, xmax = xmax, xmin

    return VisionResult(
        found=True,
        question=question,
        answer_text=answer_text,
        box_2d=(ymin, xmin, ymax, xmax),
        reasoning=reasoning,
    )


def box_to_screen_point(
    box_2d: Sequence[float],
    monitor: Mapping[str, int],
) -> tuple[int, int]:
    """Convert normalized [ymin, xmin, ymax, xmax] (0-1000) to screen pixels."""
    if len(box_2d) != 4:
        raise ValueError("box_2d must contain exactly 4 values.")

    ymin, xmin, ymax, xmax = box_2d
    center_nx = ((xmin + xmax) / 2.0) / 1000.0
    center_ny = ((ymin + ymax) / 2.0) / 1000.0

    width = max(1, int(monitor["width"]))
    height = max(1, int(monitor["height"]))
    left = int(monitor["left"])
    top = int(monitor["top"])

    target_x = left + round(center_nx * width)
    target_y = top + round(center_ny * height)

    target_x = max(left, min(left + width - 1, target_x))
    target_y = max(top, min(top + height - 1, target_y))
    return target_x, target_y


def pick_natural_target_point(
    box_2d: Sequence[float],
    monitor: Mapping[str, int],
    rng: random.Random | None = None,
) -> tuple[int, int]:
    """Pick a slightly varied point near the center inside the answer box."""
    cx, cy = box_to_screen_point(box_2d, monitor)
    ymin, xmin, ymax, xmax = box_2d
    box_w_px = ((xmax - xmin) / 1000.0) * max(1, int(monitor["width"]))
    box_h_px = ((ymax - ymin) / 1000.0) * max(1, int(monitor["height"]))

    max_dx = min(10.0, box_w_px * 0.15)
    max_dy = min(4.0, box_h_px * 0.15)
    generator = rng or random
    px = cx + round(generator.uniform(-max_dx, max_dx))
    py = cy + round(generator.uniform(-max_dy, max_dy))

    left = int(monitor["left"])
    top = int(monitor["top"])
    px = max(left, min(left + max(1, int(monitor["width"])) - 1, px))
    py = max(top, min(top + max(1, int(monitor["height"])) - 1, py))
    return px, py


def select_active_monitor(
    monitors: Sequence[Mapping[str, int]],
    cursor_pos: tuple[int, int],
) -> Mapping[str, int]:
    """Pick the physical monitor containing the cursor, falling back to primary."""
    physical = list(monitors[1:]) if len(monitors) > 1 else list(monitors)
    if not physical:
        raise RuntimeError("No display monitors detected.")

    mx, my = cursor_pos
    for mon in physical:
        left = mon["left"]
        top = mon["top"]
        if left <= mx < left + mon["width"] and top <= my < top + mon["height"]:
            return mon
    return physical[0]


def prepare_image_for_upload(image: Image.Image) -> Image.Image:
    """Downscale oversized screenshots while preserving aspect ratio."""
    width, height = image.size
    longest = max(width, height)
    if longest <= MAX_IMAGE_DIMENSION:
        return image
    scale = MAX_IMAGE_DIMENSION / float(longest)
    new_size = (max(1, round(width * scale)), max(1, round(height * scale)))
    return image.resize(new_size, Image.Resampling.LANCZOS)


def encode_image_png_bytes(image: Image.Image) -> bytes:
    """Encode a PIL Image as lossless RGB PNG bytes for crisp text & symbols."""
    prepared = prepare_image_for_upload(image).convert("RGB")
    buf = io.BytesIO()
    prepared.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


class GeminiVisionAnalyzer:
    """Vision analyzer backed by Google's `google-genai` SDK with thinking & fallback."""

    def __init__(
        self,
        api_key: str,
        model: str,
        timeout_seconds: float,
        thinking_budget: int = DEFAULT_THINKING_BUDGET,
    ) -> None:
        from google import genai
        from google.genai import types

        timeout_ms = int(timeout_seconds * 1000)
        self._types = types
        self._client = genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(
                timeout=timeout_ms,
                retry_options=types.HttpRetryOptions(attempts=1),
            ),
        )
        self._model = model
        self._thinking_budget = thinking_budget

    def _build_config(self, use_thinking: bool) -> Any:
        kwargs: dict[str, Any] = {
            "temperature": 0.0,
            "response_mime_type": "application/json",
        }
        if use_thinking and self._thinking_budget > 0:
            kwargs["thinking_config"] = self._types.ThinkingConfig(
                thinking_budget=self._thinking_budget
            )
        return self._types.GenerateContentConfig(**kwargs)

    def _candidate_models(self) -> list[str]:
        models = [self._model]
        for fallback in GEMINI_FALLBACK_MODELS:
            if fallback not in models:
                models.append(fallback)
        return models

    def analyze(self, image: Image.Image) -> VisionResult:
        image_bytes = encode_image_png_bytes(image)
        image_part = self._types.Part.from_bytes(
            data=image_bytes,
            mime_type="image/png",
        )

        last_exc: Exception | None = None
        for model_name in self._candidate_models():
            try:
                response = self._client.models.generate_content(
                    model=model_name,
                    contents=[VISION_PROMPT, image_part],
                    config=self._build_config(use_thinking=True),
                )
                return parse_vision_response(response.text or "")
            except Exception as exc:
                msg = str(exc)
                # Retry once without thinking_config if that model rejects it.
                if "thinking" in msg.lower():
                    try:
                        response = self._client.models.generate_content(
                            model=model_name,
                            contents=[VISION_PROMPT, image_part],
                            config=self._build_config(use_thinking=False),
                        )
                        return parse_vision_response(response.text or "")
                    except Exception as inner_exc:
                        last_exc = inner_exc
                else:
                    last_exc = exc

                if any(code in msg for code in ("503", "504", "429", "404")):
                    log_status("WARN", f"Model {model_name} unavailable; trying fallback.")
                    continue
                raise

        assert last_exc is not None
        raise last_exc


class OpenAIVisionAnalyzer:
    """Vision analyzer backed by OpenAI's official `openai` SDK."""

    def __init__(self, api_key: str, model: str, timeout_seconds: float) -> None:
        from openai import OpenAI

        self._client = OpenAI(api_key=api_key, timeout=timeout_seconds)
        self._model = model

    def analyze(self, image: Image.Image) -> VisionResult:
        image_b64 = base64.b64encode(encode_image_png_bytes(image)).decode("ascii")
        response = self._client.chat.completions.create(
            model=self._model,
            temperature=0.0,
            response_format={"type": "json_object"},
            messages=[
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": VISION_PROMPT},
                        {
                            "type": "image_url",
                            "image_url": {
                                "url": f"data:image/png;base64,{image_b64}",
                                "detail": "high",
                            },
                        },
                    ],
                }
            ],
        )
        content = response.choices[0].message.content or ""
        return parse_vision_response(content)


def create_analyzer(config: AppConfig) -> VisionAnalyzer:
    """Instantiate the configured Vision provider."""
    if config.provider == "openai":
        return OpenAIVisionAnalyzer(
            api_key=config.api_key,
            model=config.model,
            timeout_seconds=config.timeout_seconds,
        )
    return GeminiVisionAnalyzer(
        api_key=config.api_key,
        model=config.model,
        timeout_seconds=config.timeout_seconds,
        thinking_budget=config.thinking_budget,
    )


def capture_active_screen() -> tuple[Image.Image, dict[str, int]]:
    """Capture the monitor containing the mouse cursor."""
    import mss
    import pyautogui

    cursor_pos = pyautogui.position()
    with mss.mss() as sct:
        monitor = dict(select_active_monitor(sct.monitors, (cursor_pos.x, cursor_pos.y)))
        shot = sct.grab(monitor)
        image = Image.frombytes("RGB", shot.size, shot.rgb)
    return image, monitor


def compute_natural_duration(
    distance_px: float,
    base_duration: float,
    rng: random.Random | None = None,
) -> float:
    """Scale movement duration naturally with cursor distance (Fitts's-law style)."""
    if base_duration <= 0.0:
        return 0.0
    generator = rng or random
    scale = 0.65 + (min(1600.0, max(0.0, distance_px)) / 900.0) * 0.75
    jitter = generator.uniform(0.90, 1.12)
    return max(0.16, min(0.70, base_duration * scale * jitter))


def generate_human_path(
    start_x: int,
    start_y: int,
    end_x: int,
    end_y: int,
    steps: int,
    rng: random.Random | None = None,
) -> list[tuple[int, int]]:
    """Build a curved cubic-Bezier cursor path with a minimum-jerk velocity profile."""
    dx = float(end_x - start_x)
    dy = float(end_y - start_y)
    dist = math.hypot(dx, dy)
    if dist < 2.0 or steps <= 1:
        return [(end_x, end_y)]

    generator = rng or random
    nx, ny = -dy / dist, dx / dist

    # Gentle lateral arc scaled by travel distance; mostly single-sided curve.
    max_arc = min(95.0, dist * 0.16)
    direction = generator.choice((-1.0, 1.0))
    arc1 = direction * generator.uniform(0.35, 1.0) * max_arc
    arc2 = direction * generator.uniform(0.15, 0.75) * max_arc

    t1 = generator.uniform(0.24, 0.38)
    # Occasional slight longitudinal overshoot on longer moves for natural settling.
    long_max = 1.035 if dist > 260.0 and generator.random() < 0.35 else 0.85
    t2 = generator.uniform(0.68, long_max)

    p0 = (float(start_x), float(start_y))
    p1 = (start_x + dx * t1 + nx * arc1, start_y + dy * t1 + ny * arc1)
    p2 = (start_x + dx * t2 + nx * arc2, start_y + dy * t2 + ny * arc2)
    p3 = (float(end_x), float(end_y))

    tremor_amp = min(1.5, dist * 0.004)
    points: list[tuple[int, int]] = []
    for i in range(1, steps + 1):
        u = i / steps
        if i == steps:
            points.append((end_x, end_y))
            break

        # Minimum-jerk time warp: zero velocity & acceleration at both endpoints.
        t = (10.0 * (u**3)) - (15.0 * (u**4)) + (6.0 * (u**5))
        omt = 1.0 - t

        bx = (
            (omt**3) * p0[0]
            + 3.0 * (omt**2) * t * p1[0]
            + 3.0 * omt * (t**2) * p2[0]
            + (t**3) * p3[0]
        )
        by = (
            (omt**3) * p0[1]
            + 3.0 * (omt**2) * t * p1[1]
            + 3.0 * omt * (t**2) * p2[1]
            + (t**3) * p3[1]
        )

        # Subtle mid-flight hand tremor tapering smoothly to 0 at start & target.
        taper = math.sin(math.pi * u)
        bx += generator.uniform(-tremor_amp, tremor_amp) * taper
        by += generator.uniform(-tremor_amp, tremor_amp) * taper
        points.append((round(bx), round(by)))

    return points


def _get_cursor_pos() -> tuple[int, int]:
    """Read current screen cursor coordinates."""
    if sys.platform == "win32":
        class _Point(ctypes.Structure):
            _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

        pt = _Point()
        if ctypes.windll.user32.GetCursorPos(ctypes.byref(pt)):
            return int(pt.x), int(pt.y)
    import pyautogui

    pos = pyautogui.position()
    return int(pos.x), int(pos.y)


def _set_cursor_pos(x: int, y: int) -> None:
    """Move cursor immediately to exact DPI-aware screen coordinates."""
    if sys.platform == "win32":
        ctypes.windll.user32.SetCursorPos(int(x), int(y))
        return
    import pyautogui

    pyautogui.PAUSE = 0
    pyautogui.FAILSAFE = False
    pyautogui.moveTo(x, y, duration=0)


def move_cursor_smoothly(x: int, y: int, duration: float) -> None:
    """Move the mouse cursor along a natural curved trajectory without clicking."""
    start_x, start_y = _get_cursor_pos()
    dist = math.hypot(x - start_x, y - start_y)
    actual_duration = compute_natural_duration(dist, duration)

    if actual_duration <= 0.0 or dist < 2.0:
        _set_cursor_pos(x, y)
        return

    # ~120 Hz updates for fluid motion.
    steps = max(18, min(90, int(actual_duration * 120)))
    path = generate_human_path(start_x, start_y, x, y, steps=steps)
    step_interval = actual_duration / len(path)
    t0 = time.perf_counter()

    for idx, (px, py) in enumerate(path, start=1):
        _set_cursor_pos(px, py)
        target_time = t0 + (idx * step_interval)
        remaining = target_time - time.perf_counter()
        if remaining > 0.002:
            time.sleep(remaining - 0.001)
        while time.perf_counter() < target_time:
            pass


def _apply_no_taskbar_style(hwnd: int) -> None:
    """Mark a Win32 window as a non-activating tool window hidden from Taskbar."""
    if sys.platform != "win32" or not hwnd:
        return
    try:
        user32 = ctypes.windll.user32
        style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        new_style = (style | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE) & ~WS_EX_APPWINDOW
        user32.SetWindowLongW(hwnd, GWL_EXSTYLE, new_style)
    except Exception:
        pass


class ToastOverlay:
    """Lightweight floating status toast that never appears in the Taskbar."""

    def __init__(self) -> None:
        self._queue: queue.Queue[tuple[str, str]] = queue.Queue()
        self._stop_requested = False

    def show(self, message: str, tone: str = "info") -> None:
        """Queue a status message to display in the floating toast."""
        self._queue.put(("show", f"{tone}|{message}"))

    def close(self) -> None:
        """Request the UI loop to terminate."""
        self._queue.put(("quit", ""))

    def run_mainloop(self, stop_event: threading.Event) -> None:
        """Run the Tkinter event loop on the main thread until quit."""
        if tk is None:
            stop_event.wait()
            return

        root = tk.Tk()
        root.withdraw()
        root.overrideredirect(True)
        root.attributes("-topmost", True)
        root.attributes("-alpha", 0.90)
        if sys.platform == "win32":
            try:
                root.attributes("-toolwindow", True)
            except Exception:
                pass
        root.configure(bg="#18181b")

        label = tk.Label(
            root,
            text="",
            fg="#f4f4f5",
            bg="#18181b",
            font=("Segoe UI", 10, "bold"),
            padx=14,
            pady=8,
            justify="left",
            wraplength=420,
        )
        label.pack()

        root.update_idletasks()
        _apply_no_taskbar_style(root.winfo_id())

        hide_job: list[str | None] = [None]
        palette = {
            "info": ("#18181b", "#f4f4f5"),
            "success": ("#14532d", "#ecfdf5"),
            "warn": ("#78350f", "#fef3c7"),
            "error": ("#7f1d1d", "#fef2f2"),
        }

        def position_window() -> None:
            root.update_idletasks()
            width = root.winfo_reqwidth()
            screen_w = root.winfo_screenwidth()
            x = max(16, screen_w - width - 24)
            y = 24
            root.geometry(f"+{x}+{y}")

        def poll_queue() -> None:
            if stop_event.is_set() and not self._stop_requested:
                self._stop_requested = True
                root.destroy()
                return

            try:
                while True:
                    action, payload = self._queue.get_nowait()
                    if action == "quit":
                        self._stop_requested = True
                        root.destroy()
                        return
                    if action == "show":
                        tone, _, text = payload.partition("|")
                        bg, fg = palette.get(tone, palette["info"])
                        root.configure(bg=bg)
                        label.configure(text=text, bg=bg, fg=fg)
                        position_window()
                        _apply_no_taskbar_style(root.winfo_id())
                        root.deiconify()
                        if hide_job[0] is not None:
                            root.after_cancel(hide_job[0])
                        hide_job[0] = root.after(2800, root.withdraw)
            except queue.Empty:
                pass

            root.after(75, poll_queue)

        root.after(75, poll_queue)
        try:
            root.mainloop()
        except KeyboardInterrupt:
            stop_event.set()


class AnswerPointerApp:
    """Coordinates hotkeys, screen capture, Vision AI, and cursor movement."""

    def __init__(
        self,
        config: AppConfig,
        analyzer_factory: Callable[[AppConfig], VisionAnalyzer] = create_analyzer,
        toast: ToastOverlay | None = None,
    ) -> None:
        self._config = config
        self._analyzer_factory = analyzer_factory
        self._analyzer: VisionAnalyzer | None = None
        self._toast = toast
        self._scan_lock = threading.Lock()
        self._last_trigger_ts = 0.0
        self.stop_event = threading.Event()
        self._tray_icon: Any = None

    def attach_tray_icon(self, tray_icon: Any) -> None:
        """Keep a reference to the system tray icon for clean shutdown."""
        self._tray_icon = tray_icon

    def _notify(self, level: str, message: str, tone: str = "info") -> None:
        log_status(level, message)
        if self._toast is not None:
            self._toast.show(message, tone=tone)

    def _get_analyzer(self) -> VisionAnalyzer:
        if self._analyzer is None:
            self._analyzer = self._analyzer_factory(self._config)
        return self._analyzer

    def trigger_scan(self) -> None:
        """Start a scan in a background thread unless one is already running."""
        now = time.monotonic()
        if not self._scan_lock.acquire(blocking=False):
            log_status("SKIP", "Scan already in progress; ignoring duplicate trigger.")
            return

        if now - self._last_trigger_ts < TRIGGER_COOLDOWN_SECONDS:
            self._scan_lock.release()
            return

        self._last_trigger_ts = now
        worker = threading.Thread(target=self._run_scan_locked, daemon=True)
        worker.start()

    def _run_scan_locked(self) -> None:
        try:
            if not self._config.has_valid_key():
                self._notify(
                    "ERROR",
                    "Missing API_KEY in .env. Add your key and restart.",
                    tone="error",
                )
                return

            self._notify("INFO", "Scanning screen...", tone="info")
            image, monitor = capture_active_screen()
            analyzer = self._get_analyzer()
            result = analyzer.analyze(image)

            if not result.found or result.box_2d is None:
                self._notify("WARN", "No multiple-choice question found.", tone="warn")
                return

            target_x, target_y = pick_natural_target_point(result.box_2d, monitor)
            move_cursor_smoothly(
                target_x,
                target_y,
                duration=self._config.move_duration_seconds,
            )

            answer_preview = result.answer_text or "(selected option)"
            if result.question:
                log_status("QUESTION", result.question)
            if result.reasoning:
                log_status("REASONING", result.reasoning)
            self._notify(
                "OK",
                f"Answer: {answer_preview} -> ({target_x}, {target_y})",
                tone="success",
            )
        except TimeoutError:
            self._notify("ERROR", "Vision API request timed out.", tone="error")
        except ValueError as exc:
            self._notify("ERROR", f"Invalid model response: {exc}", tone="error")
        except Exception as exc:
            self._notify("ERROR", f"Scan failed: {exc}", tone="error")
        finally:
            self._scan_lock.release()

    def request_exit(self) -> None:
        """Signal the application to exit cleanly."""
        if not self.stop_event.is_set():
            log_status("INFO", "Exiting Vision...")
            self.stop_event.set()
            if self._tray_icon is not None:
                try:
                    self._tray_icon.stop()
                except Exception:
                    pass
            if self._toast is not None:
                self._toast.close()


def _is_win_modifier_pressed(vk_code: int) -> bool:
    """Query live Windows modifier state to avoid stuck-key issues."""
    if sys.platform != "win32":
        return False
    return bool(ctypes.windll.user32.GetAsyncKeyState(vk_code) & 0x8000)


class CtrlShiftHotkeyTracker:
    """State machine for clean Ctrl+Shift scan and Ctrl+Shift+Q exit detection.

    Triggers scan when Ctrl and Shift are both pressed and then released without
    any other key in between, preventing accidental triggers on Ctrl+Shift+Q or
    shortcuts like Ctrl+Shift+T.
    """

    def __init__(
        self,
        ctrl_keys: set[Any],
        shift_keys: set[Any],
        on_scan: Callable[[], None],
        on_exit: Callable[[], None],
        modifier_probe: Callable[[], tuple[bool, bool]] | None = None,
    ) -> None:
        self._ctrl_keys = ctrl_keys
        self._shift_keys = shift_keys
        self._on_scan = on_scan
        self._on_exit = on_exit
        self._modifier_probe = modifier_probe
        self._pressed_ctrl: set[Any] = set()
        self._pressed_shift: set[Any] = set()
        self._chord_armed = False
        self._other_key_pressed = False

    def _modifiers_active(self) -> tuple[bool, bool]:
        if self._modifier_probe is not None:
            return self._modifier_probe()
        return bool(self._pressed_ctrl), bool(self._pressed_shift)

    def on_press(self, key: Any) -> bool | None:
        """Handle a key-press event."""
        if key in self._ctrl_keys:
            self._pressed_ctrl.add(key)
        elif key in self._shift_keys:
            self._pressed_shift.add(key)
        else:
            self._other_key_pressed = True
            self._chord_armed = False
            vk = getattr(key, "vk", None)
            char = (getattr(key, "char", None) or "").lower()
            ctrl_held, shift_held = self._modifiers_active()
            if ctrl_held and shift_held and (vk == VK_Q or char in {"q", "\x11"}):
                self._on_exit()
                return False
            return None

        ctrl_held, shift_held = self._modifiers_active()
        if ctrl_held and shift_held and not self._other_key_pressed:
            self._chord_armed = True
        return None

    def on_release(self, key: Any) -> None:
        """Handle a key-release event."""
        is_ctrl = key in self._ctrl_keys
        is_shift = key in self._shift_keys
        self._pressed_ctrl.discard(key)
        self._pressed_shift.discard(key)

        if self._chord_armed and not self._other_key_pressed and (is_ctrl or is_shift):
            self._chord_armed = False
            self._on_scan()

        ctrl_held, shift_held = self._modifiers_active()
        if is_ctrl and not self._pressed_ctrl:
            ctrl_held = False
        if is_shift and not self._pressed_shift:
            shift_held = False

        if not ctrl_held and not shift_held:
            self._chord_armed = False
            self._other_key_pressed = False


def start_hotkey_listener(app: AnswerPointerApp) -> Any:
    """Start a layout-independent pynput listener for Ctrl+Shift and Ctrl+Shift+Q."""
    from pynput import keyboard

    ctrl_keys = {keyboard.Key.ctrl, keyboard.Key.ctrl_l, keyboard.Key.ctrl_r}
    shift_keys = {keyboard.Key.shift, keyboard.Key.shift_l, keyboard.Key.shift_r}

    probe: Callable[[], tuple[bool, bool]] | None = None
    if sys.platform == "win32":
        probe = lambda: (
            _is_win_modifier_pressed(VK_CONTROL),
            _is_win_modifier_pressed(VK_SHIFT),
        )

    tracker = CtrlShiftHotkeyTracker(
        ctrl_keys=ctrl_keys,
        shift_keys=shift_keys,
        on_scan=app.trigger_scan,
        on_exit=app.request_exit,
        modifier_probe=probe,
    )
    listener = keyboard.Listener(
        on_press=tracker.on_press,
        on_release=tracker.on_release,
    )
    listener.start()
    return listener


def _load_tray_image() -> Image.Image:
    """Load `app.ico` for the system tray icon, with a drawn fallback."""
    if ICON_FILE.exists():
        try:
            return Image.open(ICON_FILE)
        except Exception:
            pass
    img = Image.new("RGBA", (64, 64), (37, 99, 235, 255))
    draw = ImageDraw.Draw(img)
    draw.polygon([(18, 12), (18, 50), (28, 40), (36, 54), (42, 50), (34, 36), (48, 36)], fill="white")
    return img


def start_tray_icon(app: AnswerPointerApp) -> Any:
    """Start a Windows system tray icon (notification area, not Taskbar)."""
    try:
        import pystray
    except Exception:
        return None

    def on_scan(icon: Any, item: Any) -> None:
        app.trigger_scan()

    def on_open_log(icon: Any, item: Any) -> None:
        if not LOG_FILE.exists():
            LOG_FILE.write_text("", encoding="utf-8")
        if sys.platform == "win32":
            os.startfile(str(LOG_FILE))

    def on_quit(icon: Any, item: Any) -> None:
        app.request_exit()

    menu = pystray.Menu(
        pystray.MenuItem("Scan Screen (Ctrl+Shift)", on_scan, default=True),
        pystray.MenuItem("Open Log", on_open_log),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Quit (Ctrl+Shift+Q)", on_quit),
    )
    icon = pystray.Icon(
        "Vision",
        _load_tray_image(),
        "Vision (Ctrl+Shift to scan)",
        menu,
    )
    app.attach_tray_icon(icon)
    threading.Thread(target=icon.run, daemon=True).start()
    return icon


def acquire_single_instance_lock() -> bool:
    """Ensure only one background instance runs at a time on Windows."""
    global _MUTEX_HANDLE
    if sys.platform != "win32":
        return True
    kernel32 = ctypes.windll.kernel32
    _MUTEX_HANDLE = kernel32.CreateMutexW(None, False, "Local\\VisionAppMutex")
    if _MUTEX_HANDLE and kernel32.GetLastError() == ERROR_ALREADY_EXISTS:
        return False
    return True


def main() -> int:
    """Application entrypoint."""
    if not acquire_single_instance_lock():
        log_status("INFO", "Vision is already running in the background.")
        return 0

    config = AppConfig.from_env()
    if not config.has_valid_key():
        if prompt_first_run_setup(config.provider):
            config = AppConfig.from_env()
        else:
            log_status(
                "WARN",
                "API_KEY is not configured in .env. Exiting setup.",
            )
            return 0

    toast = ToastOverlay() if (config.show_toast and tk is not None) else None
    app = AnswerPointerApp(config=config, toast=toast)

    log_status(
        "INFO",
        f"Vision ready (provider={config.provider}, model={config.model}).",
    )
    log_status("INFO", "Hotkeys: Ctrl+Shift = Find answer | Ctrl+Shift+Q = Quit")

    if config.show_tray:
        start_tray_icon(app)

    listener = start_hotkey_listener(app)
    if toast is not None:
        toast.show("Vision running (Ctrl+Shift)", tone="info")

    try:
        if toast is not None:
            toast.run_mainloop(app.stop_event)
        else:
            while not app.stop_event.wait(timeout=0.25):
                pass
    except KeyboardInterrupt:
        app.request_exit()
    finally:
        listener.stop()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
