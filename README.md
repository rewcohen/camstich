# CamStich

Stereo USB camera → stitched panorama → **native Windows virtual camera**.

A laser cutter's lid-mounted camera sits too close to the bed for one lens to see
all of it. CamStich takes the two views from a dual-lens USB stereo camera
("3D USB Camera", side-by-side 3840×1080), stitches them into one seamless wide
image, and publishes it as **"CamStich Camera"** — a real Windows Media Foundation
camera device that every app can use, including **LightBurn 2.x** (which only lists
real cameras and cannot see OBS-style DirectShow virtual cameras).

## Install

Needs **Windows 11** (64-bit) — the native virtual camera API does not exist on Windows 10.

1. Install [Python 3.10+](https://python.org) (check *Add to PATH*).
2. Double-click **`install.bat`**. One UAC prompt installs the virtual camera
   (persists across reboots; no background service).
   - The driver DLL is self-built and unsigned — SmartScreen/Defender may warn. Expected.
   - Safe to re-run any time: it repairs or updates whatever is out of date and
     skips the UAC prompt when the driver is already current.
   - Options, from a terminal in this folder:

     | Command | What |
     |---|---|
     | `install.bat -Startup` | also start CamStich at login |
     | `install.bat -Upgrade` | download the latest version and upgrade everything (see [Upgrade](#upgrade)) |
     | `install.bat -Check` | verify the install and report available updates; changes nothing |
     | `install.bat -Python C:\path\python.exe` | use a specific Python (default: first working 3.10+ on PATH) |
     | `install.bat -Uninstall` | stop CamStich, remove camera + shortcuts |
3. Calibrate once (put something textured on the bed — a grid cutting mat works):
   ```
   python camstich.py calibrate
   ```
   A window pops up with the result (also saved as `calib_preview.jpg`); the green
   box is the output crop. Close it with the title-bar ✕.
   (Skipping this is fine: the tray app calibrates from the live view on first
   start, and tells you in its tooltip if the scene needs more texture.)

## Upgrade

```
install.bat -Upgrade
```

1. Downloads the latest version (`git pull`; needs a git clone and Git for Windows).
2. Upgrades Python packages, the virtual camera driver (UAC prompt only if the driver
   changed) and the shortcuts.
3. If CamStich was running, stops it first and starts it again at the end.

Your settings (`config.json`, `calibration.json`) are kept. It refuses to run if you
edited tracked files in this folder, so an update never overwrites your changes.
`install.bat -Check` tells you whether updates are available.

No git? Download the new version over this folder and run plain `install.bat` — it
detects the existing install and upgrades it the same way.

## Use

- **Start Menu ▸ CamStich Camera** — runs the stitcher with a tray icon
  (tooltip shows fps; right-click ▸ **Recalibrate now** / Quit). Recalibrate with
  textured material on the bed; the result pops up in its own window while the
  camera keeps streaming. Output resolution never changes (16:9 letterbox), so
  apps stay connected. Or from a terminal:
  ```
  python camstich.py run          # console mode
  python camstich.py run --tray   # tray icon mode
  ```
- Select **CamStich Camera** in LightBurn / Windows Camera / browser
  (LightBurn setup: see [Using with LightBurn](#using-with-lightburn)).
  Apps that enumerate via DirectShow see it as *"CamStich Camera (Windows Virtual Camera)"*.
- When the stitcher is not running the camera shows a grey **"waiting for camstich"**
  card — start CamStich and the picture goes live within a second.

## Using with LightBurn

CamStich was built for LightBurn 2.x, which lists only real camera devices —
"CamStich Camera" is one, so it shows up like any USB camera.

1. Mount the stereo camera in the laser lid and start CamStich.
2. Calibrate CamStich itself first, with textured material on the bed at the work
   height: tray icon ▸ **Recalibrate now** (or `python camstich.py calibrate`).
   Check that the seam in the preview is clean.
3. In LightBurn open **Window ▸ Camera Control** and pick **CamStich Camera**.
   The stitched bed view should appear.
4. Run LightBurn's own camera calibration (lens, then alignment) against
   "CamStich Camera". It needs LightBurn's AprilTags pattern; copies are in
   [lightburn/](lightburn/) — `CalibrationTags.pdf` to print, `CalibrationTags.lbrn2`
   to open in LightBurn. Details:
   [LightBurn camera calibration docs](https://docs.lightburnsoftware.com/2.2/Reference/Cameras/Calibration/).

Good to know:

- Start CamStich before (or after) LightBurn — either order works. While CamStich is
  not running LightBurn shows the grey "waiting for camstich" card.
- Recalibrating CamStich moves the picture, so redo LightBurn's **alignment**
  afterwards. The camera resolution stays the same, so LightBurn stays connected.
- Tall stock sits off the calibrated plane and ghosts at the seam. Recalibrate
  CamStich at the stock height for accurate placement.
- Only one program can use the stereo camera itself. Point LightBurn at
  "CamStich Camera", never at "3D USB Camera".

## Commands

| Command | What |
|---|---|
| `python camstich.py calibrate` | solve the left/right homography (do at stock height; redo when the camera moves) |
| `python camstich.py run [--tray]` | live stitch → virtual camera |
| `python camstich.py snapshot` | save left/right/stitched stills for debugging |
| `python camstich.py preview` | reopen the last calibration result window |
| `dist\vcamctl.exe install\|uninstall\|host` | manage the virtual camera (install/uninstall need elevation) |
| `install.bat -Upgrade` | pull the latest version, upgrade packages/driver/shortcuts, restart CamStich |
| `install.bat -Check` | health check: Python, packages, driver, shortcuts, available updates |
| `install.bat -Uninstall` | remove camera + shortcuts (keeps this folder and its settings) |

## Configuration

`config.json` (created with defaults on first run; local to this machine, not in git):

| Key | Default | Meaning |
|---|---|---|
| `camera_index` | auto | OpenCV index of the stereo camera (auto-probed for 3840×1080) |
| `camera_usb_id` | `VID_32E4&PID_0035` | USB id of the stereo camera. While it is unplugged CamStich opens no camera at all; `null` = always probe (needed for a different camera model — find its id in Device Manager ▸ Details ▸ Hardware Ids) |
| `blend_width_px` | 120 | feather width across the seam |
| `output_width` | 1920 | output width (height follows the crop aspect) |
| `output_fps` | 15 | virtual camera frame rate |
| `output` | `native` | `native` = CamStich Camera, `obs` = OBS Virtual Camera fallback (needs `pip install pyvirtualcam`) |
| `gain_match` | `true` | equalise brightness between the two lenses (they auto-expose independently) |
| `letterbox` | `true` | fixed 16:9 output with bars; `false` = tight crop (resolution changes on recalibration) |

The stitcher writes `C:\ProgramData\CamStich\vcam.json` (output geometry) for the
driver. If the output size changes (only possible with `"letterbox": false`, or after
editing `output_width`), apps must reopen the camera. Restart CamStich after editing
`config.json`.

## Troubleshooting

- **Not sure what is wrong** — run `install.bat -Check`; it names anything missing
  or out of date. Re-running `install.bat` repairs it.
- **Install fails at the driver step** — an app is holding a camera open. Close
  camera apps (LightBurn, Teams, browser tabs) and run `install.bat` again. The
  driver's own messages are shown in the installer and kept in
  `%TEMP%\camstich-install.log`.
- **Start Menu shortcut dead after moving this folder or changing Python** — the
  camera itself survives, but the shortcut points at the old path. Re-run `install.bat`.
- **Grey "waiting for camstich" card** — the stitcher isn't running. Start it.
- **Tray app does nothing / vanished** — read `camstich.log` next to `camstich.py`
  (tray mode logs everything there, including crashes). Only one instance can run;
  a second launch exits immediately.
- **Tooltip says "not calibrated"** — put textured material on the bed, then
  right-click ▸ **Recalibrate now**.
- **`the stereo camera ... is not plugged in`** / tooltip "waiting for the stereo
  camera" — plug it in; the tray app picks it up within 5 s.
- **`no camera delivering 3840x1080 found`** — the 3D USB Camera is plugged in but
  another app has it open (only one consumer at a time).
- **Another webcam's light blinks every few seconds** — CamStich is probing cameras
  to find the stereo one. It only does that while the stereo camera is plugged in
  but busy, or when `camera_usb_id` is `null`.
- **Ghosting at the seam** — object is off the calibrated plane. Recalibrate at the
  work height.
- **Driver diagnostics** — `C:\ProgramData\CamStich\vcam.log` (stream starts/stops,
  negotiated format, whether producer frames are seen). Truncate freely.
- **Rebuilding the driver** (needs VS2022 Build Tools + Windows SDK ≥ 22621):
  ```
  nuget restore vcam\VCamSample.sln
  msbuild vcam\VCamSample.sln /p:Configuration=Release /p:Platform=x64 ^
      /p:PlatformToolset=v143 /p:WindowsTargetPlatformVersion=10.0.22621.0
  ```
  Copy `vcam\x64\Release\CamStichVCam.dll` and `vcamctl.exe` to `dist\`, then run
  `install.bat`. If you change the driver: samples must stay sleep-paced to the
  advertised fps, and NV12 must stay the primary media type — otherwise LightBurn
  shows a grey screen while other apps work fine.

## Layout

```
camstich.py        stitcher CLI + tray icon + shared-memory publisher
config.json        settings          calibration.json  solved homography (generated)
install.ps1/.bat   installer         dist/             prebuilt driver + vcamctl
vcam/              driver sources (adapted from smourier/VCamSample, MIT)
tests/             camera-free tests
lightburn/         LightBurn's AprilTags calibration pattern (pdf + lbrn2)
```

Tests need no camera: `python -m pytest tests -q`.

## License

MIT — see [LICENSE](LICENSE). The driver in `vcam/` is adapted from
[smourier/VCamSample](https://github.com/smourier/VCamSample), also MIT
([vcam/LICENSE](vcam/LICENSE)).
