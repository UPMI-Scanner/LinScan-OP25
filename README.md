# LinScan-OP25

A lightweight, native Linux desktop virtual scanner, activity logger, unit ID (RID) alias manager, and isolated MP3 call recorder for **[Boatbod OP25](https://github.com/boatbod/op25)** (`multi_rx.py`).

![LinScan-OP25 Dashboard](screenshot.png)

> **Unofficial Third-Party Frontend:** LinScan-OP25 is an independent community GUI built to work alongside your existing Boatbod OP25 installation. It does not bundle or modify OP25 — all P25 demodulation and trunking is performed by [Boatbod OP25](https://github.com/boatbod/op25).

## Features

- **Scanner-Style LCD Faceplate (28 Themes):** Backlit classic scanner LCDs and dark night-mode high-contrast palettes (`[B]` / `Shift+B` to cycle, saved automatically), live signal/tuning-error meter, TSBK rate, NAC/WACN/SYSID display, and fullscreen mode (`F11`).
- **Works With Any OP25 `multi_rx.py` JSON Config:** Pass any OP25 JSON config file on the command line (`./linscan_op25.py your_config.json`). Automatically reads your system name, control channels, HTTP terminal URL/port, talkgroup tags TSV, radio ID tags TSV, whitelist, and blacklist.
- **3 Live Activity Tabs:**
  - **Summary / Channel Hits:** Per-talkgroup hit counts, cumulative airtime, last UID, and color-coded department classification (Law Enforcement, Fire/EMS, DNR/Parks, Public Works).
  - **Chronological Call History & Audio Clips:** Per-call history with per-call durations, automatic MP3 clip recording, double-click playback, and `SELECT ALL` / `▶ PLAY SEL` sequential playback via `ffplay`.
  - **UID Database & Aliases:** Tracks active radio unit IDs with hit counts — double-click any unit to tag an alias live and save it to your RID TSV.
- **Isolated Audio Recording (`REC: ● ISO`):** Creates a private `op25_isolated` PulseAudio/PipeWire virtual sink with a speaker loopback so desktop notifications and browser audio never bleed into your scanner recordings, plus automatic continuous and per-call MP3 recording with 3-day retention pruning.
- **Hold, Lockout, Favorites & Live Search:**
  - `[H]` Hold / release a talkgroup (synced cleanly with OP25's whitelist & HTTP hold state)
  - `[S]` Temp-skip active talkgroup; `[X]` lock out (avoid) talkgroups to your blacklist TSV; `[C]` clear lockouts
  - `[F]` / `[E]` Favorites mode with an interactive talkgroup picker saved to `favorites.tsv`
  - Live `FILTER:` search box and natural column sorting across all tabs
- **Freeze-Resistant & Self-Healing:** Cached LCD redraws, persistent HTTP/1.1 keep-alive polling, 25-second OP25 stall watchdog with automatic restart, and bounded table caps.

## Prerequisites

1. A working **[Boatbod OP25](https://github.com/boatbod/op25)** installation on Linux (Debian / Ubuntu / Mint / BunsenLabs / Raspberry Pi OS) with a `multi_rx.py` JSON config.
2. System packages:
   ```bash
   sudo apt update && sudo apt install -y python3-tk ffmpeg pulseaudio-utils xdg-utils
   ```
3. Your Boatbod OP25 JSON config must use the **HTTP terminal** (not curses), for example:
   ```json
   "terminal": {
       "module": "terminal.py",
       "terminal_type": "http:127.0.0.1:8081"
   }
   ```
   *(Port `8081` is recommended to avoid clashing with services on `8080`, though LinScan-OP25 reads whatever port is in your JSON.)*

## Quick Install (If You Already Have Boatbod OP25)

```bash
git clone https://github.com/UPMI-Scanner/LinScan-OP25.git
cd LinScan-OP25
./install.sh /path/to/op25/op25/gr-op25_repeater/apps
```

*(If OP25 is in `~/op25/op25/gr-op25_repeater/apps`, you can just run `./install.sh` with no arguments. The installer only copies `linscan_op25.py`, `linscan_op25_audio.py`, and the `*.example.*` files — it never overwrites OP25's `README.md` or `multi_rx.py`.)*

Or copy manually:

```bash
cp linscan_op25.py linscan_op25_audio.py /path/to/op25/op25/gr-op25_repeater/apps/
chmod +x /path/to/op25/op25/gr-op25_repeater/apps/linscan_op25*.py
```

## Running LinScan-OP25

From your Boatbod OP25 `gr-op25_repeater/apps/` directory:

```bash
# 1. Run startup diagnostics (checks JSON, multi_rx.py, TSV, SDR, audio, ffmpeg)
./linscan_op25.py --test your_config.json

# 2. Launch the scanner GUI
./linscan_op25.py your_config.json
```

If you name your config `config.json`, you can launch with simply `./linscan_op25.py`.

### Starting From Scratch?

See [`config.example.json`](config.example.json), [`talkgroups.example.tsv`](talkgroups.example.tsv), and [`rids.example.tsv`](rids.example.tsv) for a clean starting template:
1. Install Boatbod OP25 from [https://github.com/boatbod/op25](https://github.com/boatbod/op25).
2. Copy `config.example.json` to `config.json` inside `gr-op25_repeater/apps/`.
3. Update `sysname`, `control_channel_list`, `devices[0].args` (e.g. `"rtl=0"`), and `tgid_tags_file` for your local P25 system (from RadioReference).
4. Run `./linscan_op25.py --test` and then `./linscan_op25.py`.

## Keyboard Shortcuts

| Key | Action |
| :--- | :--- |
| `H` | Hold / Resume selected or active talkgroup |
| `S` | Temporary skip active talkgroup |
| `X` | Permanent lockout (avoid) to blacklist TSV |
| `C` | Clear all lockouts |
| `F` | Toggle Favorites scan mode |
| `E` | Edit Favorites list |
| `B` / `Shift+B` | Cycle LCD backlight theme forward / backward (28 themes) |
| `R` | Reload talkgroup / RID / lockout files |
| `L` | Clear session logs |
| `Q` | Quit cleanly |
| `F11` | Toggle fullscreen |

## Running the Automated Tests

LinScan-OP25 includes a headless `unittest` suite covering config parsing, LCD theme contrast, HTTP/1.1 keep-alive protocol handling, call duration/UID tracking, filtering, and MP3 clip encoding:

```bash
python3 -m unittest discover -s tests -v
```

## Credits & License

- **Decoder & Trunking Engine:** [Boatbod OP25](https://github.com/boatbod/op25) by Graham Norbury and the OP25 contributors.
- **LinScan-OP25** is an independent open-source project released under the **MIT License** (see [`LICENSE`](LICENSE)).
