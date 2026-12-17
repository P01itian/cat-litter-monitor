# Cat Litter Monitor

Local cat litter-box, drinking and eating monitor for Windows, built around
[go2rtc](https://github.com/AlexxIT/go2rtc) RTSP streams and YOLO11n ONNX
cat detection. Events stay local by default; an optional webhook can forward
them to your own server.

## Features

- Motion-gated YOLO cat detection (DirectML / CUDA / CPU)
- Litter-box visits: entry/exit screenshots, duration, digging score
- Suspected-defecation HD video clips (duration + digging heuristics)
- Drinking / eating zones from a second camera, merged into one process
- Local stats web pages with live annotated frame and snapshot button
- SQLite storage, offline event queue with retry, 15-minute visit cap
- Optional always-on-top desktop widget showing both cameras

## How it works

```text
Xiaomi camera -> go2rtc (RTSP) -> detector.py
                                   |- motion gate (cheap)
                                   |- YOLO11n cat detection
                                   |- visit state machine
                                   |- screenshots / HD clips / SQLite
                                   `- optional webhook push
```

Detection is dwell-based: a cat staying inside a configured ROI for a few
seconds counts as a visit. It does not truly see drinking or defecation, so
tune the ROI tightly around the bowl/box and expect some false positives.

## Quick start (Windows)

1. Install go2rtc and expose your camera as RTSP streams, e.g.
   `dadu_litter_sd` (subtype=1) and `dadu_litter_hd` (subtype=0).
2. Run `install.ps1` (installs Python deps, YOLO11n model and ffmpeg).
3. Copy `examples/config.litter.example.json` to `config.json` and adjust
   stream names and `roi_polygon` for your camera angle.
4. Run `run.bat`, then open http://127.0.0.1:8766/ to calibrate the ROI.

For drinking/eating zones, see `examples/config.living.example.json`
(one process, two zones). The desktop widget lives in `widget/`.

## Configuration

Key fields in `config.json`:

- `streams.sd_rtsp` / `streams.hd_rtsp`: go2rtc RTSP URLs
- `roi_polygon`: normalized [x, y] points around the litter box
- `detection.entry_confirm_sec`: dwell time before a visit is confirmed
- `push.url` / `push.token`: optional webhook (see `EVENT_API.md`)

Never commit your real `config.json` — it may contain a push token.
It is already covered by `.gitignore`.

## Tests

```powershell
python test_state_machine.py
```

## License

MIT
