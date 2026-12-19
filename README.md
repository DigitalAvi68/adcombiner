# AdCombiner

**Open-source, local-first batch video ad combiner for performance marketers, D2C brands, and video editors.**

Stop rendering **Hook × Body × CTA** combinations manually in Premiere or paying monthly SaaS fees. Drop your Hooks, Bodies, and CTAs into AdCombiner, preview platform safe zones, normalize audio, and batch-export every variant locally with FFmpeg.

## Features

- **Zero-Setup Python Backend:** Uses only Python 3 standard library + local `ffmpeg`/`ffprobe` (zero `pip` or `npm` dependencies).
- **Hook × Body × CTA Matrix:** Automatically generates all permutations (`3 Hooks × 2 Bodies × 2 CTAs = 12 Variants`) with structured naming (`Prefix_Hook_Body_CTA.mp4`).
- **Smart Normalization:**
  - Supports **9:16 (Reels/Shorts)**, **4:5 (Meta Feed)**, **1:1 (Square)**, and **16:9 (YouTube)**.
  - 3 Aspect Fit Modes: **Blurred Background** (no black bars), **Center Crop**, or **Fit Inside**.
  - Constant Frame Rate (CFR) + audio resampling to prevent A/V drift.
  - Handles silent B-roll clips automatically (injects silent stereo track so concat never fails).
  - Optional `-14 LUFS` loudness normalization for Meta/Reels ad specs.
- **Built-in Safe Zone Previewer:** Toggle **Instagram Reels**, **YouTube Shorts**, and **Meta Story** UI overlays directly over clips before or after rendering.
- **One-Click ZIP Export & Cancel Support:** Download individual variants or all rendered ads in a single `.zip`.

## Requirements

- **Python 3.10+**
- **FFmpeg** & **FFprobe** available in `PATH`

## Quick Start

```bash
git clone https://github.com/<your-username>/adcombiner.git
cd adcombiner
python server.py
```

Then open **http://127.0.0.1:8765** in your browser (on Windows, you can also double-click `start.bat`).

Click **Load Demo Clips** in the top bar to test the full pipeline in seconds without uploading your own footage.

## License

MIT License — see [LICENSE](LICENSE).
