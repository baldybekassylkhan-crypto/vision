# Vision

<p align="center">
  <img src="logo.png" alt="Vision logo" width="128" />
</p>

A lightweight Windows desktop utility in Python that listens for a global hotkey, captures the active monitor, asks a multimodal Vision AI to identify the best multiple-choice answer on screen, and smoothly moves your mouse cursor along a natural curved path to it (without clicking).

## Features

- **Global hotkeys (layout-independent on Windows)**:
  - `Ctrl+Shift` — Scan the current screen and move the cursor to the best answer
  - `Ctrl+Shift+Q` — Quit cleanly (or right-click the tray icon → **Quit**)
- **Windows Per-Monitor DPI awareness**: Calls `SetProcessDpiAwareness(2)` before initializing screen capture and cursor control so coordinates stay accurate on 125% / 150% / 200% scaled displays and multi-monitor setups.
- **Strict JSON + normalized `box_2d` coordinates**: Uses `[ymin, xmin, ymax, xmax]` on a `0–1000` grid and maps the box center back to exact monitor pixels.
- **Duplicate-trigger protection**: Ignores repeated `Ctrl+Shift` presses while a scan is already running.
- **Silent background mode**: Runs without a Taskbar button or top-right popup by default, with logs written to `app.log` and a system tray icon.

## Setup (Windows)

1. **Create and activate a virtual environment** (recommended):

   ```powershell
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   ```

2. **Install dependencies**:

   ```powershell
   pip install -r requirements.txt
   ```

3. **Configure your API key**:

   Copy `.env.example` to `.env` and add your API key:

   ```powershell
   Copy-Item .env.example .env
   ```

   Edit `.env`:

   ```ini
   PROVIDER=gemini
   API_KEY=your_real_api_key_here
   ```

   - For **Gemini** (`PROVIDER=gemini`, default model `gemini-3.5-flash-lite`), get a key from Google AI Studio.
   - For **OpenAI** (`PROVIDER=openai`, default model `gpt-4o`), set `PROVIDER=openai` and provide your OpenAI key in `API_KEY`.

## Usage

Run the app from the `answer-pointer` folder:

```powershell
python main.py
```

- Open a practice quiz, trivia game, or sample multiple-choice question on your screen.
- Press and release **`Ctrl+Shift`** to scan the monitor where your cursor currently is.
- The cursor will smoothly glide to the center of the chosen answer option without clicking (and without showing a top-right popup).
- Press **`Ctrl+Shift+Q`** (or right-click the tray icon → **Quit**) anytime to exit.

## Configuration Options (`.env`)

| Variable | Default | Description |
| --- | --- | --- |
| `PROVIDER` | `gemini` | `gemini` or `openai` |
| `API_KEY` | *(required)* | API key for the selected provider |
| `MODEL` | `gemini-3.5-flash-lite` / `gpt-4o` | Optional model name override |
| `REQUEST_TIMEOUT` | `35` | Vision API timeout in seconds |
| `THINKING_BUDGET` | `2048` | Gemini reasoning budget in tokens (`0` to disable) |
| `MOVE_DURATION` | `0.25` | Smooth cursor movement time in seconds (`0` for instant) |
| `SHOW_TOAST` | `false` | Show small floating status toast (`true` / `false`) |
| `SHOW_TRAY` | `true` | Show system tray icon (`true` / `false`) |
